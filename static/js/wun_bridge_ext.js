/**
 * wun_bridge_ext.js — iyou_wun-Specific TauriBridgeClient Extensions
 *
 * Loaded immediately after the canonical, byte-identical static/js/bridge_client.js
 * synced from omni_social. Attaches iyou_wun's 4 app-specific hooks onto
 * TauriBridgeClient.prototype without modifying bridge_client.js:
 *   1. syncKeysToServer / flushPendingKeySync / window.syncNostrPubkeyIfAvailable
 *   2. setProfileMetadata (RFC-006 Kind 0 enclave push)
 *   3. _runPendingSovereignMigration (Tier 1 -> sovereign graph re-sign)
 *   4. getEffectivePubkey(options) (silent passive-probe guard)
 */
(function () {
    "use strict";

    var client = typeof window !== "undefined" ? window.bridgeClient : null;
    if (!client || !client.constructor || !client.constructor.prototype) {
        return;
    }

    var Proto = client.constructor.prototype;

    function isHex64(val) {
        return typeof val === "string" && /^[0-9a-fA-F]{64}$/.test(val);
    }

    function readCsrf() {
        if (typeof window.getCsrfToken === "function") {
            return window.getCsrfToken();
        }
        return "";
    }

    // 1. Enclave Secp256k1 key sync to iyou_wun Django session / UserLinkDeck
    Proto.syncKeysToServer = function (nostrPubkeyHex) {
        if (!nostrPubkeyHex || !isHex64(nostrPubkeyHex)) return;
        var sessionDid = (typeof window.CURRENT_SESSION_DID === "string") ? window.CURRENT_SESSION_DID : "";
        if (!sessionDid || sessionDid === "None" || sessionDid === "") {
            return;
        }
        try {
            fetch("/api/auth/sync-keys/", {
                method: "POST",
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": readCsrf()
                },
                body: JSON.stringify({ nostr_pubkey_hex: nostrPubkeyHex })
            }).then(function (res) {
                if (res.status === 401) {
                    window.pendingKeySync = nostrPubkeyHex;
                    try {
                        if (typeof localStorage !== "undefined") {
                            localStorage.setItem("nostr_pubkey_hex", nostrPubkeyHex);
                        }
                    } catch (e) { /* ignore storage quotas */ }
                } else if (res.ok && window.pendingKeySync) {
                    window.pendingKeySync = null;
                }
            }).catch(function () { /* background sync is best-effort */ });
        } catch (e) { /* ignore */ }
    };

    Proto.flushPendingKeySync = function () {
        var pending = window.pendingKeySync;
        if (!pending || !isHex64(pending)) return;
        this.syncKeysToServer(pending);
    };

    // Flush parked key sync once the bridge WebSocket finishes opening.
    if (typeof Proto._resolveOpenWaiters === "function" && !Proto._wunOpenHookInstalled) {
        var baseResolveOpenWaiters = Proto._resolveOpenWaiters;
        Proto._resolveOpenWaiters = function (socket) {
            var res = baseResolveOpenWaiters.call(this, socket);
            try {
                if (typeof this.flushPendingKeySync === "function") {
                    this.flushPendingKeySync();
                }
            } catch (e) { /* ignore */ }
            return res;
        };
        Proto._wunOpenHookInstalled = true;
    }

    // 2. Update profile metadata on the local enclave authority (RFC-006)
    Proto.setProfileMetadata = async function ({ profile_id, handle, display_name, avatar_url, banner_url, bio } = {}) {
        if (!this.socket || this.socket.readyState !== WebSocket.OPEN) {
            console.info("[Bridge] Enclave bridge is offline, skipping SET_PROFILE_METADATA");
            return;
        }
        try {
            var payload = {
                type: "SET_PROFILE_METADATA",
                profile_id: profile_id || "",
                handle: handle !== undefined ? String(handle).replace(/^@/, "").trim() : undefined,
                display_name: display_name !== undefined ? String(display_name).trim() : undefined,
                avatar_url: avatar_url || undefined,
                banner_url: banner_url || undefined,
                bio: bio || undefined
            };
            this.socket.send(JSON.stringify(payload));
        } catch (err) {
            console.warn("[Bridge] Error sending SET_PROFILE_METADATA frame:", err);
        }
    };

    // 3. Re-sign the social graph inherited from a graduated did:web account
    Proto._runPendingSovereignMigration = async function () {
        var pending = window.PENDING_SOVEREIGN_MIGRATION;
        var did = String(window.USER_DID || window.CURRENT_SESSION_DID || "");
        if (!pending || this._sovereignMigrationStarted || did.indexOf("did:key:") !== 0) {
            return;
        }
        var contacts = Array.isArray(pending.contacts) ? pending.contacts : [];
        var bookmarks = Array.isArray(pending.bookmarks) ? pending.bookmarks : [];
        if (!contacts.length && !bookmarks.length) {
            window.PENDING_SOVEREIGN_MIGRATION = null;
            return;
        }
        this._sovereignMigrationStarted = true;
        var self = this;
        try {
            var templates = [];
            if (contacts.length) {
                templates.push({
                    kind: 3,
                    content: "",
                    tags: contacts
                        .filter(function (c) { return c && isHex64(c.pubkey || ""); })
                        .map(function (c) {
                            return ["p", c.pubkey.toLowerCase(), c.relay || "wss://relay.iyou.me", c.petname || ""];
                        })
                });
            }
            if (bookmarks.length) {
                templates.push({
                    kind: 10004,
                    content: "",
                    tags: bookmarks
                        .filter(function (id) { return isHex64(id || ""); })
                        .map(function (id) { return ["e", id.toLowerCase()]; })
                });
            }
            for (var i = 0; i < templates.length; i++) {
                var template = templates[i];
                template.created_at = Math.floor(Date.now() / 1000);
                var signed = await self.signEvent(template);
                if (signed && signed.id) {
                    await self.broadcastToRelays(signed);
                }
            }
            await fetch("/api/account/graduation-ack/", {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": readCsrf()
                },
                credentials: "same-origin"
            });
            window.PENDING_SOVEREIGN_MIGRATION = null;
            if (typeof window.showToast === "function") {
                window.showToast("Sovereign social graph restored", "success");
            }
        } catch (err) {
            console.warn("[Bridge] Sovereign graph migration deferred:", err);
            self._sovereignMigrationStarted = false;
        }
    };

    // 4. Silent passive-probe-safe effective pubkey resolver
    Proto.getEffectivePubkey = async function (options) {
        var opts = options || {};
        var isPassive = opts.silent === true;
        var hasSession = !!(window.IS_AUTHENTICATED || window.userPubkey || window.userNpub);

        var resolveKey = function () {
            if (window.activeProfile) {
                var ap = window.activeProfile.nostr_pubkey_hex || window.activeProfile.pubkey_hex || window.activeProfile.pubkey;
                if (isHex64(ap)) return ap.toLowerCase();
            }
            try {
                var ls = localStorage.getItem("nostr_pubkey_hex");
                if (isHex64(ls)) return ls.toLowerCase();
            } catch (e) { /* ignore */ }
            if (typeof window.userPubkey !== "undefined" && isHex64(window.userPubkey)) {
                return window.userPubkey.toLowerCase();
            }
            return null;
        };

        var key = resolveKey();
        if (key) return key;

        if (!isPassive && this.socket && (this.socket.readyState === WebSocket.OPEN || this.socket.readyState === WebSocket.CONNECTING)) {
            try {
                if (this.socket.readyState === WebSocket.OPEN) {
                    this.socket.send(JSON.stringify({ type: "get_profile" }));
                }
            } catch (e) { /* ignore */ }

            var start = Date.now();
            while (Date.now() - start < 1500) {
                await new Promise(function (res) { setTimeout(res, 100); });
                key = resolveKey();
                if (key) return key;
            }
        }

        if (isPassive) {
            return null;
        }
        var msg = "Unlock iyou_home to sync your Nostr key";
        if (!hasSession) {
            throw new Error(msg);
        }
        if (typeof window.showToast === "function") {
            window.showToast(msg, true);
        }
        throw new Error(msg);
    };

    // React to canonical meshProfileSync events to sync L1+ operational pubkeys
    // (never L0 Anchor) and trigger pending sovereign graph migration.
    function handleWunProfileSync(prof) {
        if (!prof || typeof prof !== "object") return;
        var rawProfLevel = prof.level !== undefined ? prof.level : prof.derivation_index;
        var profLevel = rawProfLevel !== undefined && rawProfLevel !== null
            ? (typeof rawProfLevel === "string" ? parseInt(rawProfLevel, 10) : rawProfLevel)
            : undefined;
        var isOperationalPersona = (profLevel === undefined || (!isNaN(profLevel) && profLevel >= 1));
        var sessionDid = (typeof window.CURRENT_SESSION_DID === "string") ? window.CURRENT_SESSION_DID.trim() : "";
        var profDid = prof.did ? String(prof.did).trim() : "";
        var isSessionMatch = (!sessionDid || !profDid || profDid === sessionDid);

        if (isOperationalPersona && isSessionMatch) {
            var syncedHex = prof.nostr_pubkey_hex || prof.pubkey_hex || prof.pubkey || "";
            if (syncedHex && isHex64(syncedHex)) {
                try { localStorage.setItem("nostr_pubkey_hex", String(syncedHex).toLowerCase()); } catch (e) { /* ignore */ }
                client.syncKeysToServer(String(syncedHex).toLowerCase());
            } else {
                client.flushPendingKeySync();
            }
        }

        if (window.PENDING_SOVEREIGN_MIGRATION && String(window.USER_DID || "").indexOf("did:key:") === 0) {
            client._runPendingSovereignMigration();
        }
    }

    window.addEventListener("meshProfileSync", function (e) {
        handleWunProfileSync((e && e.detail) || window.activeProfile);
    });

    if (window.activeProfile) {
        handleWunProfileSync(window.activeProfile);
    }

    /**
     * Post-login pubkey sync: dispatch POST /api/auth/sync-keys/ with the
     * enclave-synced key cached in localStorage or on the active profile.
     */
    window.syncNostrPubkeyIfAvailable = function () {
        var pubkey = null;
        try { pubkey = localStorage.getItem("nostr_pubkey_hex"); } catch (e) { /* ignore */ }
        if (!pubkey || !isHex64(pubkey)) {
            var ap = window.activeProfile;
            pubkey = ap ? (ap.nostr_pubkey_hex || ap.pubkey_hex || null) : null;
        }
        if (!pubkey || !isHex64(pubkey)) return;
        if (typeof window.bridgeClient === "undefined" || !window.bridgeClient || !window.bridgeClient.syncKeysToServer) return;
        window.bridgeClient.syncKeysToServer(pubkey.toLowerCase());
    };
})();
